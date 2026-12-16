"""Lab matching (nearest lab with everything → fewest labs → unavailable items) and split orders."""
from datetime import time, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import FamilyMember
from bookings.models import Booking, Notification
from diagnostics.models import Category, DiagnosticTest, HealthPackage
from partners.matching import best_split, haversine_km, rank_by_distance, attach_offers, _load_items
from partners.models import DiagnosticPartner, PartnerServiceArea, PartnerSlot, PartnerTestPricing

User = get_user_model()

HOME = {'lat': 17.4474, 'lng': 78.3762}          # patient pin (Hitec City)


class LabMatchingBase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            phone_number='+919876500001', first_name='Asha', last_name='Rao', city='Hyderabad',
            date_of_birth='1990-01-01', gender='FEMALE', is_phone_verified=True,
        )
        self.client.force_authenticate(self.user)
        cat = Category.objects.create(name='Pathology', slug='pathology')
        mk = lambda name, code, price: DiagnosticTest.objects.create(  # noqa: E731
            name=name, code=code, category=cat, description=name, base_price=Decimal(price), is_available=True)
        self.cbc = mk('CBC', 'CBC', '300')
        self.lipid = mk('Lipid Profile', 'LIP', '600')
        self.vitd = mk('Vitamin D', 'VITD', '1200')
        self.rare = mk('Rare Genetic Panel', 'RARE', '9000')
        self.tomorrow = timezone.now().date() + timedelta(days=1)

        # near: 0.5 km, CBC + Lipid · mid: ~4 km, everything but Rare · far: ~9 km, Vit D only
        self.near = self.lab('Near Labs', 17.4500, 78.3800, [self.cbc, self.lipid], fee='50')
        self.mid = self.lab('Mid Labs', 17.4300, 78.4100, [self.cbc, self.lipid, self.vitd], fee='100')
        self.far = self.lab('Far Labs', 17.4000, 78.4500, [self.vitd], fee='80')

    def lab(self, name, lat, lng, tests, fee='0', pincode='500081', home=True):
        u = User.objects.create_user(phone_number=f'+91900{User.objects.count():07d}',
                                     first_name=name, role='LAB_STAFF', is_phone_verified=True)
        p = DiagnosticPartner.objects.create(
            user=u, centre_name=name, license_number=f'LIC-{name}', contact_person='x', contact_phone='+919000000000',
            contact_email='x@example.com', address_line=f'{name} road', city='Hyderabad', state='Telangana',
            pincode='500032', latitude=Decimal(str(lat)), longitude=Decimal(str(lng)), offers_home_collection=home,
            home_collection_fee=Decimal(fee), status='ACTIVE', menu_mode=DiagnosticPartner.MENU_CUSTOM,
        )
        for t in tests:
            PartnerTestPricing.objects.create(partner=p, test=t, is_available=True)
        PartnerServiceArea.objects.create(partner=p, city='Hyderabad', pincode=pincode)
        p.slot = PartnerSlot.objects.create(partner=p, date=self.tomorrow, start_time=time(9), end_time=time(10), max_capacity=5)
        p.slot2 = PartnerSlot.objects.create(partner=p, date=self.tomorrow, start_time=time(11), end_time=time(12), max_capacity=5)
        return p

    def plan(self, tests, mode='HOME_COLLECTION', **extra):
        body = {'service_mode': mode, 'test_ids': [t.pk for t in tests], 'city': 'Hyderabad', 'pincode': '500081',
                'latitude': HOME['lat'], 'longitude': HOME['lng'], **extra}
        res = self.client.post('/api/bookings/lab-plan/', body, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        return res.data


class LabPlanTests(LabMatchingBase):
    def test_haversine(self):
        self.assertAlmostEqual(haversine_km(17.385, 78.4867, 17.385, 78.4867), 0.0)
        self.assertAlmostEqual(haversine_km(17.385, 78.4867, 17.485, 78.4867), 11.12, places=1)
        self.assertIsNone(haversine_km(None, 1, 2, 3))

    def test_nearest_lab_with_everything_wins(self):
        data = self.plan([self.cbc, self.lipid])
        self.assertEqual(data['strategy'], 'SINGLE_LAB')
        self.assertTrue(data['complete'])
        leg = data['plan']['legs'][0]
        self.assertEqual(leg['partner']['id'], self.near.pk)
        self.assertLess(leg['partner']['distance_km'], 1)
        self.assertEqual(data['plan']['totals']['total_amount'], 950.0)        # 300 + 600 + 50 visit
        self.assertEqual([a['partner']['id'] for a in data['alternatives']], [self.mid.pk])

    def test_falls_back_to_a_farther_lab_that_has_everything(self):
        data = self.plan([self.cbc, self.vitd])
        self.assertEqual(data['strategy'], 'SINGLE_LAB')
        self.assertEqual(data['plan']['legs'][0]['partner']['id'], self.mid.pk)
        self.assertEqual(data['alternatives'], [])

    def test_splits_across_the_fewest_labs_when_no_lab_has_everything(self):
        self.mid.test_pricings.filter(test=self.vitd).update(partner_paused=True)   # Vit D now only at Far
        data = self.plan([self.cbc, self.lipid, self.vitd])
        self.assertEqual(data['strategy'], 'SPLIT')
        self.assertTrue(data['complete'])
        legs = data['plan']['legs']
        self.assertEqual([leg['partner']['id'] for leg in legs], [self.near.pk, self.far.pk])
        self.assertEqual(legs[0]['test_ids'], [self.cbc.pk, self.lipid.pk])
        self.assertEqual(legs[1]['test_ids'], [self.vitd.pk])
        # Each lab charges its own visit: 900 + 50 at Near, 1200 + 80 at Far.
        self.assertEqual(data['plan']['totals']['total_amount'], 2230.0)
        self.assertEqual(data['plan']['totals']['home_collection_fee'], 130.0)
        self.assertIn('split across 2 labs', data['message'])

    def test_reports_items_no_lab_offers_and_plans_the_rest(self):
        data = self.plan([self.cbc, self.rare])
        self.assertFalse(data['complete'])
        self.assertEqual([u['id'] for u in data['unavailable']], [self.rare.pk])
        self.assertEqual(data['strategy'], 'SINGLE_LAB')
        self.assertEqual(data['plan']['legs'][0]['test_ids'], [self.cbc.pk])
        self.assertIn('Rare Genetic Panel', data['message'])

    def test_nothing_offered(self):
        data = self.plan([self.rare])
        self.assertEqual(data['strategy'], 'NONE')
        self.assertIsNone(data['plan'])

    def test_home_collection_only_uses_labs_that_collect_at_the_pincode(self):
        PartnerServiceArea.objects.filter(partner=self.near).delete()
        data = self.plan([self.cbc])
        self.assertEqual(data['plan']['legs'][0]['partner']['id'], self.mid.pk)
        data = self.plan([self.cbc], pincode='999999')
        self.assertEqual(data['strategy'], 'NONE')

    def test_centre_visit_ignores_service_areas(self):
        PartnerServiceArea.objects.filter(partner=self.near).delete()
        data = self.plan([self.cbc], mode='CENTRE_VISIT', pincode='')
        self.assertEqual(data['plan']['legs'][0]['partner']['id'], self.near.pk)

    def test_without_coordinates_still_plans_by_city(self):
        data = self.plan([self.cbc, self.lipid], latitude=None, longitude=None)
        self.assertEqual(data['strategy'], 'SINGLE_LAB')
        self.assertIsNone(data['plan']['legs'][0]['partner']['distance_km'])

    def test_needs_a_location(self):
        res = self.client.post('/api/bookings/lab-plan/', {'service_mode': 'CENTRE_VISIT', 'test_ids': [self.cbc.pk]}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data['code'], 'location_required')

    def test_respects_max_labs(self):
        self.mid.delete()
        lone = self.lab('Lone Labs', 17.46, 78.39, [self.rare])
        data = self.plan([self.cbc, self.vitd, self.rare], max_labs=2)
        self.assertEqual(data['strategy'], 'NONE')
        self.assertIn('more than 2 labs', data['message'])
        data = self.plan([self.cbc, self.vitd, self.rare])
        self.assertEqual(data['strategy'], 'SPLIT')
        self.assertEqual({leg['partner']['id'] for leg in data['plan']['legs']}, {self.near.pk, self.far.pk, lone.pk})

    def test_best_split_prefers_the_lab_covering_more(self):
        partners = [self.near, self.mid, self.far]
        self.mid.test_pricings.filter(test=self.vitd).update(partner_paused=True)
        cands = rank_by_distance(partners, HOME['lat'], HOME['lng'])
        items = _load_items([self.cbc.pk, self.vitd.pk], [])
        attach_offers(cands, items)
        legs = best_split(cands, set(items), 3)
        self.assertEqual({c.partner.pk for c, _ in legs}, {self.near.pk, self.far.pk})


class SplitOrderTests(LabMatchingBase):
    def setUp(self):
        super().setUp()
        self.mid.test_pricings.filter(test=self.vitd).update(partner_paused=True)

    def body(self, **extra):
        return {
            'service_mode': 'HOME_COLLECTION',
            'collection_address': '16-32, Madhapur', 'collection_city': 'Hyderabad', 'collection_pincode': '500081',
            'legs': [
                {'partner_id': self.near.pk, 'slot_id': self.near.slot.pk, 'test_ids': [self.cbc.pk, self.lipid.pk]},
                {'partner_id': self.far.pk, 'slot_id': self.far.slot.pk, 'test_ids': [self.vitd.pk]},
            ],
            **extra,
        }

    def create(self, **extra):
        res = self.client.post('/api/bookings/split/', self.body(**extra), format='json')
        self.assertEqual(res.status_code, 201, res.data)
        return res.data

    def test_creates_one_booking_per_lab_under_one_order(self):
        data = self.create()
        group, bookings = data['group'], data['bookings']
        self.assertTrue(group['is_multi_lab'])
        self.assertEqual(group['lab_count'], 2)
        self.assertEqual(group['patient_count'], 1)
        self.assertEqual(group['booking_count'], 2)
        self.assertEqual(group['partner_name'], 'Near Labs + Far Labs')
        self.assertEqual([b['partner'] for b in bookings], [self.near.pk, self.far.pk])
        self.assertEqual([[i['item_name'] for i in b['items']] for b in bookings], [['CBC', 'Lipid Profile'], ['Vitamin D']])
        self.assertEqual(Decimal(group['total_amount']), Decimal('2230.00'))
        self.assertEqual([lab['items'] for lab in group['labs']], [['CBC', 'Lipid Profile'], ['Vitamin D']])

    def test_one_checkout_pays_every_lab_and_notifies_each(self):
        group_ref = self.create()['group']['group_ref']
        res = self.client.post(f'/api/bookings/group/{group_ref}/pay-advance/', {'payment_mode': 'UPI'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        rows = Booking.objects.filter(group_ref=group_ref)
        self.assertEqual({b.booking_status for b in rows}, {'AWAITING_PARTNER_CONFIRMATION'})
        self.assertEqual(sum(b.advance_amount_paid for b in rows), Decimal('669.00'))
        for lab in (self.near, self.far):
            lab.slot.refresh_from_db()
            self.assertEqual(lab.slot.booked_count, 1)
            self.assertTrue(Notification.objects.filter(user=lab.user, booking__partner=lab, title='New booking received').exists())
        msg = Notification.objects.filter(user=self.user, notification_type='PAYMENT_RESULT').latest('pk').message
        self.assertIn('1 patient at 2 labs', msg)

    def test_pay_at_collection_checks_every_lab(self):
        self.far.accepts_pay_at_collection = False
        self.far.save()
        data = self.create()
        self.assertFalse(data['group']['payment_options']['pay_at_collection']['available'])
        self.assertIn('Far Labs', data['group']['payment_options']['pay_at_collection']['reason'])
        res = self.client.post(f"/api/bookings/group/{data['group']['group_ref']}/pay-at-collection/")
        self.assertEqual(res.status_code, 400)

    def test_cancel_cancels_every_lab(self):
        group_ref = self.create()['group']['group_ref']
        self.client.post(f'/api/bookings/group/{group_ref}/pay-advance/', {'payment_mode': 'UPI'}, format='json')
        res = self.client.post(f'/api/bookings/group/{group_ref}/cancel/', {'reason': 'Changed plans'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual({b.booking_status for b in Booking.objects.filter(group_ref=group_ref)}, {'CANCELLED'})
        for lab in (self.near, self.far):
            self.assertTrue(Notification.objects.filter(user=lab.user, notification_type='BOOKING_CANCELLED').exists())

    def test_household_split(self):
        kid = FamilyMember.objects.create(user=self.user, name='Ravi Rao', relationship='CHILD',
                                          date_of_birth='2015-01-01', gender='MALE')
        data = self.create(patients=[{'patient_type': 'SELF'}, {'patient_type': 'FAMILY_MEMBER', 'family_member_id': kid.pk}])
        self.assertEqual(data['group']['patient_count'], 2)
        self.assertEqual(data['group']['booking_count'], 4)
        # One visit per lab: each lab's fee is shared by the two patients.
        near_fees = [Decimal(b['home_collection_fee']) for b in data['bookings'] if b['partner'] == self.near.pk]
        self.assertEqual(sum(near_fees), Decimal('50.00'))

    def test_partner_sees_only_its_own_siblings(self):
        from bookings.serializers import BookingDetailSerializer
        from bookings import workflow as wf
        self.create()
        b = Booking.objects.get(partner=self.near)
        members = BookingDetailSerializer(b, context={'audience': wf.PARTNER}).data['group_members']
        self.assertEqual({m['partner_id'] for m in members}, {self.near.pk})
        patient_view = BookingDetailSerializer(b, context={'audience': wf.PATIENT}).data['group_members']
        self.assertEqual(len(patient_view), 2)

    def test_rejects_item_the_lab_does_not_offer(self):
        body = self.body()
        body['legs'][1]['test_ids'] = [self.cbc.pk]
        body['legs'][0]['test_ids'] = [self.lipid.pk, self.vitd.pk]
        res = self.client.post('/api/bookings/split/', body, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('does not currently offer', res.data['message'])
        self.assertFalse(Booking.objects.exists())

    def test_rejects_the_same_test_at_two_labs_and_duplicate_labs(self):
        body = self.body()
        body['legs'][1]['test_ids'] = [self.vitd.pk, self.cbc.pk]
        res = self.client.post('/api/bookings/split/', body, format='json')
        self.assertEqual(res.data['code'], 'duplicate_item')
        body = self.body()
        body['legs'][1]['partner_id'] = self.near.pk
        res = self.client.post('/api/bookings/split/', body, format='json')
        self.assertEqual(res.data['code'], 'duplicate_lab')

    def test_full_slot_at_one_lab_creates_nothing(self):
        self.far.slot.booked_count = 5
        self.far.slot.save()
        res = self.client.post('/api/bookings/split/', self.body(), format='json')
        self.assertEqual(res.status_code, 409)
        self.assertFalse(Booking.objects.exists())

    def test_centre_visits_cannot_overlap(self):
        res = self.client.post('/api/bookings/split/', self.body(service_mode='CENTRE_VISIT'), format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'slot_overlap')
        body = self.body(service_mode='CENTRE_VISIT')
        body['legs'][1]['slot_id'] = self.far.slot2.pk
        res = self.client.post('/api/bookings/split/', body, format='json')
        self.assertEqual(res.status_code, 201, res.data)

    @override_settings(BOOKING_MAX_LABS_PER_ORDER=1)
    def test_lab_limit(self):
        res = self.client.post('/api/bookings/split/', self.body(), format='json')
        self.assertEqual(res.status_code, 400)
